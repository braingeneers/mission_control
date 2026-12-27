# Utilization

## The numbers

The shared numbers are the `nrp-cluster` skill's own (`references/utilization-policy.json`, section "Resource sizing and
utilization"): GPU utilization above 40% of the request on GPU jobs, limits within 20% of requests, at most 400 concurrent
jobs. The monitor checks the GPU floor and the job cap. The 20% limit rule is documented only: nothing here checks it.

`nrp-util-check --policy` prints the effective policy and says which keys come from the shared file and which from a local
override. A built-in copy of the shared file is the fallback (a test checks they are equal).

## Optional: local rules

A person or lab may add stricter rules without touching the shared file: `<state dir>/utilization-policy.local.json`
(default `~/.local/state/nrp-monitor/`; set `NRP_UTIL_POLICY_LOCAL` for another path). It is read after the shared file.
The shared policy supplies CPU and memory bands, the small-pod exemption, and the account threshold even without a local file.

| Key | Effect |
| --- | --- |
| `lab_floor` | flag CPU, memory or GPU used under this fraction of the request |
| `cpu_band`, `memory_band` | flag use outside `[low, high]` times the request |
| `small_pod_exempt` (`cpu`, `memory_bytes`) | pods at or below both skip the two bands (the floor still applies) |
| `account_block_after_violating_pods` | the summary counts the account's pods outside the bands and says when it passes this; pods younger than `--min-age` are listed apart (`+N started under 5 min ago`), since they read low until they load their data (Hunter 2026-11-18). The account alarm still adds them in |
| `max_concurrent_jobs`, `gpu_floor`, `limit_to_request_tolerance` | may only be stricter than the shared value: a lower job cap or tolerance, a higher GPU floor |

A value that would loosen a shared number is ignored with a one-line warning. Example (the owner of the original machine uses
exactly this; copy `scripts/templates/utilization-policy.local.json.example`):

```json
{"max_concurrent_jobs": 40, "lab_floor": 0.4, "cpu_band": [0.2, 2.0], "memory_band": [0.2, 1.5],
 "small_pod_exempt": {"cpu": 1, "memory_bytes": 2000000000}, "account_block_after_violating_pods": 4}
```

About `small_pod_exempt`: NRP's policy page says only that its CPU and memory restrictions "do not apply to pods requesting 1 CPU core and 2GB memory". It does not say Gi, and does not say smaller requests are exempt. A pod requesting `2Gi` is 2,147,483,648 bytes, which is above the 2,000,000,000 in the example, so it would not count as exempt. If your NRP Violations page shows 1 CPU / 2Gi pods are not counted, set `memory_bytes` to 2147483648.

## The checker

`nrp-util-check PREFIX...` reads NRP's own metrics (thanos): requests from `kube_pod_container_resource_requests`, CPU from
`container_cpu_usage_seconds_total`, memory working set and RSS, GPU from `DCGM_FI_DEV_GPU_UTIL`, averaged over the last 10
minutes; kubectl only for pod state. Memory is judged both ways: NRP's own namespace recording rules use RSS (no file cache, so
it reads lower than the working set) and its violation counter is not readable, so a pod is outside a memory band if either
measure is (Hunter 2026-11-18: "error on the side of caution"). A flagged memory line shows both (`rss X.XGi N%`). The
cost is an occasional extra resize or "spiky" wake for a cache-heavy job. Flagging is separate from sizing: sizes never come from the
working set (see Sizing below). One line per flagged pod plus a summary (it counts the account's violating pods when the NRP username is configured).

Each flagged line ends `[tag] rule=R`: `gpu` (any GPU flag), `nrp` (a CPU or memory band that NRP counts as a violation)
or `lab` (only the lab floor flagged it; NRP does not count it). The monitor reads that token (an older line without it is
read from its tag).

## Running task observations

**Measured GPU flags (`rule=gpu`) trigger an automatic safety stop** for a registered running stage, judged on the DCGM
samples since GPU container start (the latest running.startedAt among GPU containers). Warmup ends at the first of 3 consecutive
samples at 80% or more (2 samples when they span 2 minutes). A warm pod needs 3 minutes of post-warm samples and is stopped when
their mean is under NRP's floor. A pod not warm by 15 minutes (`gpu_ramp_up_minutes` can raise this to 20) is stopped, once a sample from that time or later shows it. Without a
GPU start time the monitor waits; with no sample history, or after 3 consecutive failed history queries, it stops on the flag's window mean after `gpu_ramp_up_minutes`. The stop saves logs, deletes the owned Job (watch-only tasks too), records util/gpu
and wakes the coordinator once with GPU %, model, CPU %, warmup seconds, post-warm mean and CPU throttling when known. A retry
with the same manifest and shipped code is refused. The stop bypasses the judge, fixer and waiver. Flags without a measured DCGM
reading remain observations. The 1 h warning and 90 min stop remain backstops for jobs that alternate phases.

An NRP CPU or memory band flag (`rule=nrp`, LOW or HIGH) waits through pod ramp-up:
25% of measured stage runtime, capped at 15 minutes, or 10 minutes without measured history.
Age comes from the flag line (pod start time); an unknown age is treated as past ramp-up. During ramp-up there is no stop, restart, wake or grace timer;
one event per pod records the wait. After ramp-up the flag requires action. A resumable
stage with RSS (program memory) and CPU measurements is resized by the sizing rule (`sizing.memory_sizing`: limit = max(1.15 x P, P + 300 MiB), request = limit / 1.2; CPU request = the CPU rule under "Sizing and the lab 40% floor") and restarted without
failure or retry use. Otherwise the coordinator is woken once with mean, peak, current and
proposed requests and a grace deadline; a spiky workload gets a smaller-shard/resumability warning.
An NRP review cannot close with “no change”. Lab-only observations retain judge/fixer review.

`nrp_violation_grace_minutes` in config.json defaults to 30, from the first NRP flag after ramp-up of
that Job. A still-violating registered task Job is stopped after grace, or immediately when
our account’s offenders reach `account_block_after_violating_pods - 1` (normally 3).
Other accounts are excluded from this count; the namespace-wide blocked-submit diagnosis is unchanged.
Logs are saved and S3 outputs retained; the task goes to its coordinator and the owner receives
one safety-stop notice. Other users' Jobs are never stopped by this action. Missing sizing
measurements defer resizing, never the safety deadline. Multi-container stages use separate measurements for each container.

Resuming a task after a band wake or stop clears the old grace timer and wake/stop flags
and marks affected stages `coordinator_sized`. Operator `task resize` also sets this marker.
These stages wake the coordinator once with the measurements instead of auto-restarting;
grace and safety stops still apply.

A monitor-chosen utilization restart never sets memory below the one memory rule applied to the largest memory the pod has shown so far
(live and stored per-pod RSS peaks, any saved `memory.peak`, OOM limits) or below the stage's recorded size; the event logs the values it set
and the ones it replaced. A sizing canary (`sizing_canary`) is never shrunk by it: when its peak fits NRP's exemption (one container,
1 CPU, request at most 2,000,000,000 bytes, limit 2,400,000,000) it restarts at that exempt size, otherwise it is not restarted smaller, the
coordinator gets the numbers with "stage the download first (prestage Job) or stream inputs; see spec C3", and a LOW stop of a non-exempt pod
stays a stop. A stop of a stage that declares 5 GB or more of input per pod also carries a download/ramp hint.
It also never shrinks memory (any request or limit below the running one) while the flagged pod is still in memory ramp-up (25% of
measured runtime, 30 min without history) or while some pods have no RSS peak yet: the coordinator is woken with the numbers and
"automatic memory shrink refused (...)", and the safety stop at the end of the grace still happens. Growth restarts are unaffected.

Use `nrp-monitor task stage NAME STAGE --done-s3 s3://bucket/key` to replace its done marker.
The URI must name one exact object, with no trailing slash; the old and new markers are logged.

Use `nrp-monitor task resize NAME [--stage S] [--cpu X] [--mem Y]` or
`nrp-monitor task restart NAME [--stage S]`. The equivalent fixer commands are
`NRP_TASK=NAME nrp-task resize [--stage S] [--cpu X] [--mem Y]` and `nrp-task restart [--stage S]`.
Replacement saves diagnostics, deletes the registered Job and queues submission for the next pass;
it cancels stale queued wakes and uses no failure/retry/owner notice. Terminal tasks are refused. A failed stage is refused too, with "resume the stage first (`task resume NAME`), then resize".
Memory sizing comes from a passing sizing record (program memory, anon + shmem), never from the Thanos working set or `memory.peak`;
see Sizing below. A recorded OOM limit is a minimum strictly above the killed limit (killed limit x the Tier 0 factor 1.3) unless a successful lower-size measurement on the same stage (new commit or
image) supersedes it. An OOM on a record-sized stage allows one raised retry; the record is then stale and the next submit needs a fresh measuring Job.

## Sizing and the lab 40% floor

Sizes come from one script and one record (nrp-cluster SKILL, "Sizing"): `limit = max(1.15 x P, P + 300 MiB)` with P the largest
anon+shmem peak, `request = limit / 1.2` (equal from 100 pods/Jobs). CPU limit is at least measured peak x 1.10; the request is the smallest whole number
of cores whose limit (1.2 x, equal from 100) reaches that, never below the mean rounded up to 0.1 core; with no measured peak the manifest's request and limit are kept as submitted. A CPU request above
max(1 core, mean / 0.20) is not lowered: the record is held for the coordinator. The lab 40% floor does not apply to such a CPU
request. Replay a saved record offline, from `scripts/`: `python3 -m nrp_monitor.sizing RECORD.json --peak CORES`. The monitor's submit path
applies the record (`stage.sizing_applied`), locks the size (`coordinator_sized`) and refuses a fan-out without a passing record
(`SIZING HOLD`, one `sizing-hold` digest row; the stage stays pending, nothing is deleted). `nrp-monitor task sizing-gate NAME STAGE`
shows the decision without changing state (`--stage-json FILE...` previews draft stages, or a whole TASK.json, for a task that is not registered yet). The record is written and
judged automatically when the measuring Job is done (`sizing-record` digest row; the owner is woken only on a refusal or an unbuildable
record). Stages that share one `sizing.record` are one fan-out for the gate, waves, the 400-Job cap and the ramp cap. A
`small_gpu_stage` (30 GPU-minutes or less, one pod) needs no record; the GPU floor stop still applies to it. Tasks registered before the `sizing_gate_since` key (epoch seconds, `config.json`) are exempt from the record
requirement (the ledger caps still apply) until `sizing_grandfather_until` (`config.json`, `YYYY-MM-DD`, default 2026-12-17). After that date any new
submit of a fan-out needs a record; running Jobs are never touched. The digest's "Sizing gate" section says how many tasks are still grandfathered.

Rules for a running pod under the lab floor (CPU/memory only, never the GPU floor; no CPU rule for a CPU request sized as above): under 40% for more than 30 minutes after ramp-up,
one automatic restart at the record size per stage per commit when the stage is resumable; if fewer than 30 minutes remain, let it
finish; otherwise stop it and block the stage for redesign. A second flag invalidates the record. A restart needs a size at least 20%
different that comes from a record; otherwise the stage stops once, the coordinator is woken once with the feasibility verdict, and
nothing restarts to the same size. GPU pods have no let-it-finish exception.

Exempt pods (at most 1 CPU and 2,000,000,000 bytes, re-tested after every resize, GPU pods never) count toward the lab cap but are
never stopped for CPU/memory bands. The record verdict honors this too: `apply_sizing_record` judges the pod after sizing it (init containers
included), and a pod whose sized requests fall inside the exemption gets that size with `verdict: exempt` instead of NRP- or lab-infeasible
(a run too short for a post-ramp mean is accepted for such a pod); above the exemption it is refused as before. Missing data never creates a new deletion; an already scheduled NRP stop keeps its deadline
(a pod seen back in band is released); fan-outs are blocked. At a scheduled stop's deadline a successful read decides (still out of band: stop;
in band, finished or gone: release). If metrics stay down the deadline is kept and re-checked every pass, and the stop happens only once a read works or
30 minutes past the deadline when a pod read shows it still Running; no read at all never deletes. A successful read with the pod in band also resets the
flag clock, so a later re-flag starts a fresh grace period.

Both judge and fixer still receive per-pod peaks and ages, request and limit, OOM history and the record verdict; the judge must cite
the numbers, cannot edit files and cannot run state-changing task commands. The fixer alone edits manifests, resubmits or splits inputs.

## Account ledger, safeguards, shadow mode

- **Ledger** (`nrp-util-check --sizing-ledger`, read in the submit path under `submit.lock`): out-of-band pods across all projects by
  `nrp.ai/username`, including unannotated `workflows-*`/`nf-*` pods, plus unfinished Jobs and non-exempt pods in ramp-up. Two NRP-band
  offenders block all new submits. More than max(10% of running pods, 5) lab-only offenders block new fan-outs (nothing is deleted).
  The job cap is `max_concurrent_jobs` (NRP's 400, shared default; submits stay staggered).
- **Waves:** the first wave is at most 10 pods with at most 3 non-exempt pods ramping at once (Running pods younger than their stage's ramp window; Pending pods
  do not count, as NRP's rules look at Running pods). The ramp window comes from the measuring Job's record (`time_to_band_seconds`: memory and CPU inside NRP's 20%
  band), clamped to 5-15 minutes, 15 without a record; over 15 minutes the gate refuses (prestage, stream or redesign). `advance_waves` raises Job parallelism in staggered
  sub-waves (`stage.wave` in `task.json`) once the first wave is past its window and the account has no offenders; a wave that has waited 30 minutes opens anyway while the
  account's NRP offenders are under the cap (missing data still blocks). Ledgers are read per namespace.
  staggered sub-waves (`stage.wave` in `task.json`) once the first wave is measured and the account has no offenders.
- **Circuit breaker:** if more than 30% of replacement stages in the last hour are re-flagged (`reflag` events), or utilization deletions (`restart` plus `stop` events)
  exceed `sizing_deletions_per_hour` (default 10), resize/restart actions go observe-only, a `sizing-breaker` digest row is written and Hunter gets one DM. It clears itself after
  24 h with no trigger condition, or with `nrp-monitor sizing-breaker clear` (`status` shows it); each clear is a digest row. Safety stops stay active.
  `sizing_deletions_per_hour` (default 10), resize/restart actions go observe-only and Hunter gets one DM
  (`sizing-breaker.json` in the state dir; delete it to re-arm). Safety stops stay active.
- **NRP drift (weekly):** hash of the policy page text and the Thanos `req.rules` memory expressions (`sizing-policy-drift.json`).
  A refusal while the ledger shows no offenders re-checks immediately; RED ALERT already holds every submit until a server-side
  dry-run passes.
- **Production telemetry:** pods emit `NRP_SIZING`; the monitor collects them when pods finish (`stage.sizing_fleet`). The record goes
  stale when fleet p95 peak exceeds 0.9 x limit or the median mean is under 0.5 x request, and the next submit is re-measured.
- **Weekly numbers** (digest, "Sizing health"): offender pod-minutes and peak simultaneous offenders, share of pod-hours under 40%,
  OOMs per 100 pods and at a just-set limit, restarts per completed pod and no-op restarts, share of fan-out pods with a valid record,
  pod-hours lost to stops, admission refusals. Events: `sizing-events.jsonl` in the state dir.
- **Shadow mode (rollout, PULSE test period):** the restart/stop rules that are new (no-op-restart refusal, second ten-minute NRP window,
  lab-floor decision) do not act. Each logs what it would do next to what the live path did: digest rows `sizing-shadow`
  ("<stage> <pod>: would ...; live: ...") and per-pod `stage.sizing_windows` in `task.json`. The existing NRP safety stops, the GPU floor
  and RED ALERT are live and never shadowed, paused or circuit-broken. Prevention (record gate, ledger caps, waves, exempt rule,
  missing-data rule, drift check, health numbers) is live.

NRP bands (`rule=nrp`) use the deterministic action path above for both LOW and HIGH,
including watch-only tasks. After ramp-up they bypass review cooldowns. Missing measurements
and spiky workloads require coordinator action before the safety deadline; they cannot be
closed with “no change”.

For legacy chains and standalone registrations, the existing strike handling remains separate.

## Historical util failure waivers

Superseded for CPU/memory by the lab-floor rule above once it leaves shadow mode: a pod that stays under 40% is a redesign, not a waiver
(there is no waiver for a GPU stage or an NRP band, as before). During the shadow period the live path still honors waivers and the
shadow log records what the new rule would have done.

A healthy, I/O-bound Job can sit under the lab floor for hours; deleting it would lose work. The util fix agent may then end
with `UTIL_OK: <one paragraph of evidence>` (the Job is still running and progressing, the flag is utilization only, a
resubmit would lose work or break the task notes). **The script decides, not the agent.** It accepts the waiver only if all
hold:

1. the failure class is `util`;
2. the flag's rule is `lab`: never an NRP-band flag (those count toward NRP's account limit, so a waiver could cost a strike),
   never a GPU flag, and not a GPU stage; no recent flag on the task's pods came from an NRP band;
3. the Job exists and is Running when the script checks (the agent's claim is not used);
4. the task has used fewer than `util_waiver_max` waivers (default 3; `config.json` key or `NRP_MONITOR_UTIL_WAIVER_MAX`;
   0 turns waivers off).

If any check fails, nothing changes: the owner gets the usual stop, with the refusal reason in it and in the task's events.
When accepted, the failure is cleared, the stage goes back to running, no retry is used, nobody is messaged, and a record
`{job, pod, reason (at most 400 characters), at, until}` is kept on the task. `until` is now plus `util_waiver_hours` (default
6; `config.json` key or `NRP_MONITOR_UTIL_WAIVER_HOURS`). For that long, or until the Job ends or is resubmitted, the lab-floor
flag of that Job is not recorded again; NRP-band and GPU flags are never suppressed, and the account alarm is not affected. A
`util-waived` digest line and a task event record it, `task show NAME` lists the waivers (active or ended), and when the task
has a handoff a Fix log entry says so. After `until`, a Job that is still running and flagged again goes through the fix agent
again and may be waived again until the cap; then the owner is asked.

Before delivering an NRP band warning about a specific pod, the monitor rechecks the stage submission and the running pod's Kubernetes UID. It drops the warning if the submission or pod is gone or has changed. If T3 already accepted the warning while the coordinator was busy, the message asks the coordinator to check the same pod before acting. A warning that the monitor stopped a Job still reports the stop.
